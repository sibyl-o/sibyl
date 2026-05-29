"""Integration test for the persistent DxKernel daemon client (ADR-007 A2).

Exercises the real ``sibyl-dx serve`` process end-to-end: ping, NN parity vs the
NumPy twin, a Heston price, process reuse, daemon survival after a handler error,
and transparent restart-on-crash. Skips when the compiled binary is absent
(opam-less CI shards); the OCaml-side handler logic is covered by
``ocaml/test/test_kernel_handlers.ml``.

Run locally after ``cd ocaml && dune build``::

    uv run pytest tests/unit/trading/hedging/test_dx_kernel.py -o "addopts=" -q
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.ocaml import kernel
from sibyl.trading.hedging.policy_inference import load_policy

VECTORS_PATH = Path(__file__).resolve().parents[3] / "shared_test_vectors" / "nn_reference.json"
_SPEC = json.loads(VECTORS_PATH.read_text())


@pytest.fixture
def dx():
    try:
        k = kernel.DxKernel()
    except kernel.OCamlKernelUnavailable:
        pytest.skip("sibyl-dx binary not built (cd ocaml && dune build)")
    try:
        yield k
    finally:
        k.close()


def test_ping(dx):
    resp = dx.ping()
    assert resp["pong"] is True
    assert "nn.forward" in resp["methods"]


def test_nn_forward_matches_twin(dx, tmp_path):
    net = _SPEC["net"]
    inputs = [v["input"] for v in _SPEC["vectors"]]
    out = dx.nn_forward(net, inputs)

    net_path = tmp_path / "net.json"
    net_path.write_text(json.dumps(net))
    policy = load_policy(net_path)

    assert len(out) == len(inputs)
    for i, x in enumerate(inputs):
        twin = float(policy.forward(np.array(x, dtype=np.float64))[0])
        assert out[i][0] == pytest.approx(twin, rel=1e-12, abs=1e-15)


def test_reuses_one_process(dx):
    # Two calls must hit the same long-lived process (the whole point of A2).
    dx.ping()
    pid1 = dx._proc.pid
    dx.ping()
    assert dx._proc.pid == pid1


def test_price_heston(dx):
    r = dx.request(
        "price.heston",
        {
            "spot": 100,
            "strike": 100,
            "v0": 0.04,
            "kappa": 1.5,
            "theta": 0.04,
            "sigma": 0.3,
            "rho": -0.6,
            "tte_days": 90,
        },
    )
    assert r["price"] > 0.0


def test_handler_error_does_not_kill_daemon(dx):
    with pytest.raises(kernel.KernelError):
        dx.request("bogus.method")
    # A handler-level error must NOT restart the daemon — same process survives
    # and the next call still works.
    pid_before = dx._proc.pid
    assert dx.ping()["pong"] is True
    assert dx._proc.pid == pid_before


def test_restart_on_crash(dx):
    dx.ping()
    pid1 = dx._proc.pid
    # Simulate a daemon crash.
    dx._proc.kill()
    dx._proc.wait()
    # The next request transparently spawns a fresh daemon.
    assert dx.ping()["pong"] is True
    assert dx._proc.pid != pid1
