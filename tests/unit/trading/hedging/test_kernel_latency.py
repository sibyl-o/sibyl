"""A2 latency benchmark — the warm DxKernel daemon vs spawn-per-call.

This is the empirical justification for the ADR-007 A2 persistent kernel: a
warm ``DxKernel`` round-trip should be dramatically cheaper than ``call_ocaml``,
which pays ~30-80 ms of OCaml/Core process startup on *every* call. We run the
*same* nn-forward both ways and assert the warm path's mean latency is well
under the spawn path's, then report both so a regression (e.g. the daemon
secretly respawning per call) shows up as a shrinking gap.

Skips when the compiled binary is absent (opam-less CI shards) — same contract
as the other kernel tests; the OCaml side is gated by ``dune test``.

Run locally after ``cd ocaml && dune build``::

    uv run pytest tests/unit/trading/hedging/test_kernel_latency.py -o "addopts=" -q -s
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from sibyl.ocaml import kernel
from sibyl.ocaml.kernel import DxKernel, call_ocaml

_VECTORS = Path(__file__).resolve().parents[3] / "shared_test_vectors" / "nn_reference.json"


@pytest.fixture(scope="module")
def _net() -> dict:
    net: dict = json.loads(_VECTORS.read_text())["net"]
    return net


@pytest.fixture
def _require_ocaml() -> None:
    try:
        kernel.ocaml_binary_path()
    except kernel.OCamlKernelUnavailable:
        pytest.skip("sibyl-dx binary not built (cd ocaml && dune build)")


def _mean_ms(fn, n: int) -> float:
    # Discard the first call (cold cache / connect) from the timed sample.
    fn()
    t0 = time.perf_counter()
    for _ in range(n):
        fn()
    return (time.perf_counter() - t0) / n * 1000.0


def test_warm_kernel_beats_spawn(_require_ocaml, _net) -> None:
    inputs = [[0.1, -0.2]]
    k = DxKernel()
    try:
        # Warm up the daemon (spawn + first request) before timing.
        k.nn_forward(_net, inputs)
        warm_ms = _mean_ms(lambda: k.nn_forward(_net, inputs), n=30)
        ping_ms = _mean_ms(lambda: k.request("ping"), n=30)
    finally:
        k.close()
    # call_ocaml spawns a fresh process each call — the thing A2 removes.
    spawn_ms = _mean_ms(lambda: call_ocaml("nn-forward", {"weights": _net, "inputs": inputs}), n=8)

    print(
        f"\n[A2 latency] warm nn_forward={warm_ms:.3f}ms  ping={ping_ms:.3f}ms  "
        f"spawn nn_forward={spawn_ms:.3f}ms  speedup={spawn_ms / max(warm_ms, 1e-6):.1f}x"
    )
    # The warm path must be materially faster. A conservative bar (5x) keeps the
    # test from flaking on a loaded CI box while still catching a daemon that
    # silently respawns per call (which would make the two roughly equal).
    assert warm_ms < spawn_ms, f"warm {warm_ms:.3f}ms not < spawn {spawn_ms:.3f}ms"
    assert spawn_ms / max(warm_ms, 1e-6) > 5.0, (
        f"expected >5x speedup, got {spawn_ms / max(warm_ms, 1e-6):.1f}x "
        f"(warm={warm_ms:.3f}ms spawn={spawn_ms:.3f}ms)"
    )
