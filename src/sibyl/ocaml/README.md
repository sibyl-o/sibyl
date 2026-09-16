# OCaml Quant-Kernel Bridge (ADR-007)

Python's synchronous *call* interface into the compiled OCaml Sibyl-DX engine
(`ocaml/`), which owns the production pricing and hedge-policy math (Black-Scholes,
SABR, Heston, Rough Heston, Bates, SVI surfaces, and the deep-hedger NN forward
pass). Where `src/sibyl/ipc/` is fire-and-forget file IPC over `/tmp/sibyl-dx/*.json`
— good for the trading loop but it cannot return a value — this package lets Python
issue a request and **block for the result** over JSON-over-stdio (or a Unix-domain
socket). See `docs/adr/007-ocaml-quant-kernel-transport.md` for the full rationale.

The first payoff: retiring hand-maintained Python re-implementations of OCaml math
(the NumPy NN twin in `sibyl.trading.hedging.policy_inference`) by validating them
against — and eventually replacing them with — the real engine.

## Two ways to call

| API | Transport | Cost / call | Use for |
|-----|-----------|-------------|---------|
| `call_ocaml()` / `nn_forward()` | spawn `sibyl-dx <subcommand>`, one process per call | ~30-80 ms OCaml/Core startup | offline parity checks, per-chain batch work |
| `DxKernel` / `get_kernel()` | persistent warm `sibyl-dx serve` daemon | sub-ms round-trip after warmup | per-tick hot paths (market maker, beta hedge) |

Both speak the **same wire protocol** — newline-delimited JSON `{"id", "method", "params"}`
→ `{"id", "result"}` / `{"id", "error"}`. `call_ocaml` is the single-spawn shim; `DxKernel`
amortizes the process startup over many calls against a kernel that stays warm.

### `DxKernel` (the persistent client)

`DxKernel` holds a long-lived connection and serializes requests under a lock (the wire is
one ordered request/response stream, so it is thread-safe). Prefer the process-wide singleton:

```python
from sibyl.ocaml import get_kernel

kernel = get_kernel()                      # lazy, thread-safe singleton
out = kernel.nn_forward(net, inputs)       # sub-ms after warmup
px = kernel.request("price.heston", {"spot": 100, "strike": 100, ...})
```

Available methods (dispatched by `ocaml/lib/kernel/handlers.ml`): `ping`, `nn.forward`,
`price.bs` / `iv.bs`, `price.heston` / `iv.heston`, `svi.total_variance` / `svi.iv`,
`price.sabr` / `iv.sabr`, `price.american`, `price.bates`, `price.rough_heston`.

## Subprocess vs. socket mode

`DxKernel` picks its transport at construction, and a missing daemon degrades **latency,
never correctness**:

- **Private stdio (default).** With no socket configured, the client spawns its own
  `sibyl-dx serve` subprocess and talks over its pipes. One warm daemon per client — the
  behaviour every existing call site and test relies on.

- **Shared socket (opt-in).** Set `$SIBYL_DX_KERNEL_SOCK` (or pass `socket_path=`) to connect
  to a `sibyl-dx serve -socket PATH` daemon that the whole sibyl-dx systemd fleet shares — one
  warm kernel for all clients, thread-per-connection (handlers are pure, so connections share
  no mutable state). Shipped as `deploy/systemd-user/sibyl-dx-kernel.service`, off the hot path
  until the fleet opts in. If the socket is down/absent the client **transparently falls back to
  spawning a private stdio daemon**; on the next request after the daemon recovers it re-attaches
  to the socket and reaps the fallback (`_reset_transport` tears down *both* transports so they
  stay mutually exclusive — no orphaned subprocess across a down→up recovery).

```bash
# point a per-tick host at the shared kernel
export SIBYL_DX_KERNEL_SOCK=/run/sibyl/dx-kernel.sock
```

### Binary resolution

When a transport must spawn (the `call_ocaml` shim, or the stdio/fallback daemon), the
`sibyl-dx` binary is resolved in order:

1. `$SIBYL_DX_BIN`
2. `<repo>/ocaml/_build/default/bin/main.exe` — the built executable that `deploy/systemd`
   runs directly (not an installed `sibyl-dx` on `PATH`).

In socket mode the binary is resolved **lazily** (only needed for the spawn fallback), so a
consumer host that never built OCaml can still attach to a shared daemon. In spawn mode it is
resolved **eagerly** to fail fast.

## Error handling

Two exception types, so callers can fall back to a Python implementation rather than crash:

| Exception | Meaning |
|-----------|---------|
| `OCamlKernelUnavailable` (a `FileNotFoundError`) | the compiled binary could not be located — build it (`cd ocaml && dune build`) or set `$SIBYL_DX_BIN` |
| `KernelError` (a `RuntimeError`) | the kernel ran but returned an `{"error": ...}` payload, exited non-zero, timed out, or its connection died |

`DxKernel.request()` is **self-healing and fail-soft**:

- **Bounded, correlated reads.** Each attempt has one response deadline (default
  `timeout=30.0`), including partial lines. The shared `ipc.json_rpc` reader uses
  ready descriptor bytes and requires the response ID to match the pending
  request. A timeout or mismatched reply resets the transport before retrying.
- **Transport vs. handler errors.** A dropped connection / broken pipe / non-JSON line is a
  *transport* failure: the transport is torn down and rebuilt, up to `restart_limit` (default 3)
  attempts per call. A `{"error": ...}` from the handler is a *real result*, not a transport
  fault — it is surfaced immediately (carrying a `"<method>:"` prefix) without resetting the
  connection. After exhausting retries, `request()` raises `KernelError` with the last failure.

The `call_ocaml` shim raises `OCamlKernelUnavailable` if the binary is missing, and `KernelError`
on a non-zero exit, an `{"error": ...}` response, or non-JSON stdout.

## Files

| File | Purpose |
|------|---------|
| `kernel.py` | `DxKernel`, `call_ocaml`, `nn_forward`, `get_kernel`, `ocaml_binary_path`, and the `KernelError` / `OCamlKernelUnavailable` exceptions. |
| `__init__.py` | Re-exports the public surface above. |

## Related

- `src/sibyl/ipc/` — the file-based (fire-and-forget) OCaml bridge this complements.
- `sibyl.trading.hedging.policy_inference` — the NumPy NN twin whose parity is CI-enforced
  against this kernel (`tests/unit/trading/hedging/test_nn_ocaml_parity.py`).
- `ocaml/lib/kernel/handlers.ml` — the OCaml-side dispatch shared by the one-shot subcommands
  and the `serve` daemon.
- `docs/adr/007-ocaml-quant-kernel-transport.md` — the transport decision and phase history.
