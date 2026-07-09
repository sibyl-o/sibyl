"""Integration test for the persistent DxKernel daemon client (ADR-007 A2).

Exercises the real ``sibyl-dx serve`` process end-to-end. Two transports:

* **stdio** (default): ping, NN parity vs the NumPy twin, a Heston price, process
  reuse, daemon survival after a handler error, transparent restart-on-crash.
* **shared Unix-domain socket** (``-socket PATH`` daemon + ``socket_path=`` /
  ``$SIBYL_DX_KERNEL_SOCK``): socket mode is selected, two clients share one
  daemon, handler errors survive, and a missing daemon falls back to spawn.

Skips when the compiled binary is absent (opam-less CI shards); the OCaml-side
handler logic is covered by ``ocaml/test/test_kernel_handlers.ml``.

Run locally after ``cd ocaml && dune build``::

    uv run pytest tests/unit/trading/hedging/test_dx_kernel.py -o "addopts=" -q
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from sibyl.ocaml import kernel
from sibyl.trading.hedging.policy_inference import load_policy

VECTORS_PATH = Path(__file__).resolve().parents[3] / "shared_test_vectors" / "nn_reference.json"
_SPEC = json.loads(VECTORS_PATH.read_text())


@pytest.fixture
def dx(monkeypatch):
    # Pin spawn (stdio) mode regardless of ambient env: a developer who exported
    # SIBYL_DX_KERNEL_SOCK to use the shared daemon would otherwise flip these
    # stdio tests into socket mode (leaving _proc None → AttributeError).
    monkeypatch.delenv("SIBYL_DX_KERNEL_SOCK", raising=False)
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


# ── shared Unix-domain-socket transport (ADR-007 A2) ────────────────────────


def _require_binary():
    try:
        return kernel.ocaml_binary_path()
    except kernel.OCamlKernelUnavailable:
        pytest.skip("sibyl-dx binary not built (cd ocaml && dune build)")


def _spawn_daemon(binary, sock_path):
    """Start a ``serve -socket`` daemon and block until it ACCEPTS connections.

    Probes by connecting, not by file existence — a stale socket file from a
    prior daemon (the rebind case) exists immediately but isn't being listened
    on until the new daemon unlinks + rebinds.
    """
    proc = subprocess.Popen(  # noqa: S603 - trusted in-repo binary, no shell
        [str(binary), "serve", "-socket", str(sock_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10.0
    while True:
        if proc.poll() is not None:
            pytest.fail("daemon exited before listening on its socket")
        try:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.connect(str(sock_path))
            probe.close()
            return proc  # daemon is accepting
        except OSError:
            pass
        if time.monotonic() > deadline:
            proc.kill()
            pytest.fail("daemon did not start listening within 10s")
        time.sleep(0.05)


@pytest.fixture
def sock_dir():
    """A SHORT-path temp dir for Unix sockets.

    pytest's tmp_path on macOS lives under /private/var/folders/… and exceeds
    the 104-byte ``sun_path`` limit — bind fails with "File name too long".
    Sockets (and only sockets) go here; everything else keeps using tmp_path.
    """
    d = Path(tempfile.mkdtemp(prefix="dxk-", dir="/tmp"))  # noqa: S108 - sun_path limit
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def dx_socket(sock_dir):
    """A shared ``sibyl-dx serve -socket`` daemon + a socket-mode DxKernel.

    Yields ``(kernel, daemon_proc, socket_path)``. The daemon is started here
    (not by the client) so socket-mode clients carry no ``_proc`` of their own.
    """
    binary = _require_binary()
    sock_path = sock_dir / "kernel.sock"
    proc = _spawn_daemon(binary, sock_path)
    k = kernel.DxKernel(socket_path=sock_path)
    try:
        yield k, proc, sock_path
    finally:
        k.close()
        proc.kill()
        proc.wait()


def test_socket_mode_selected(dx_socket):
    k, _proc, _sock = dx_socket
    resp = k.ping()
    assert resp["pong"] is True
    # The socket transport is active — no private subprocess was spawned.
    assert k._sock is not None
    assert k._proc is None


def test_socket_mode_price(dx_socket):
    k, _proc, _sock = dx_socket
    r = k.request(
        "price.bs",
        {"spot": 100, "strike": 100, "tte": 1.0, "vol": 0.2, "rate": 0.05, "is_call": True},
    )
    assert r["price"] > 0.0


def test_socket_shared_by_two_clients(dx_socket):
    k1, proc, sock_path = dx_socket
    k2 = kernel.DxKernel(socket_path=sock_path)
    try:
        assert k1.ping()["pong"] is True
        assert k2.ping()["pong"] is True
        # One daemon serves both clients; neither spawned its own.
        assert k1._proc is None
        assert k2._proc is None
        assert proc.poll() is None
    finally:
        k2.close()


def test_socket_handler_error_survives(dx_socket):
    k, proc, _sock = dx_socket
    with pytest.raises(kernel.KernelError):
        k.request("bogus.method")
    # A handler error must not kill the shared daemon nor our connection.
    assert k.ping()["pong"] is True
    assert proc.poll() is None


def test_env_var_selects_socket_mode(dx_socket, monkeypatch):
    _k, _proc, sock_path = dx_socket
    monkeypatch.setenv("SIBYL_DX_KERNEL_SOCK", str(sock_path))
    k = kernel.DxKernel()
    try:
        assert k.ping()["pong"] is True
        assert k._sock is not None
        assert k._proc is None
    finally:
        k.close()


def test_falls_back_to_spawn_when_daemon_absent(tmp_path):
    _require_binary()
    missing = tmp_path / "nonexistent.sock"
    k = kernel.DxKernel(socket_path=missing)
    try:
        # No daemon at that path → connect fails → spawn a private stdio daemon.
        assert k.ping()["pong"] is True
        assert k._sock is None
        assert k._proc is not None
    finally:
        k.close()


def test_socket_concurrent_interleaved(dx_socket):
    # The whole justification for the socket transport over the stdio daemon:
    # many connections served CONCURRENTLY with no response crossing between
    # them. Drive raw sockets so we control interleaving (write A and B, THEN
    # read both) — a serialized/global-mutex daemon could not be distinguished
    # by the sequential two-client test above, but is caught here.
    _k, proc, sock_path = dx_socket

    def _open():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(sock_path))
        return s, s.makefile("rw", encoding="utf-8")

    sa, fa = _open()
    sb, fb = _open()
    try:
        fa.write(json.dumps({"id": "A", "method": "ping"}) + "\n")
        fa.flush()
        fb.write(json.dumps({"id": "B", "method": "ping"}) + "\n")
        fb.flush()
        # Read B first, then A — each must get ITS OWN id back.
        resp_b = json.loads(fb.readline())
        resp_a = json.loads(fa.readline())
        assert resp_a["id"] == "A"
        assert resp_b["id"] == "B"
    finally:
        sa.close()
        sb.close()

    # N threads hammering distinct connections — assert zero id crossings.
    crossed: list[str] = []

    def _worker(tag: str) -> None:
        s, f = _open()
        try:
            for i in range(40):
                rid = f"{tag}.{i}"
                f.write(json.dumps({"id": rid, "method": "ping"}) + "\n")
                f.flush()
                if json.loads(f.readline()).get("id") != rid:
                    crossed.append(rid)
        finally:
            s.close()

    threads = [threading.Thread(target=_worker, args=(t,)) for t in "WXYZ"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert crossed == []
    assert proc.poll() is None  # daemon survived the concurrent load


def test_stale_socket_rebind(sock_dir):
    # gmk Restart=always / tmpfs reboot leaves a stale socket file behind; the
    # daemon must unlink it before binding, else the restart fails EADDRINUSE.
    binary = _require_binary()
    sock_path = sock_dir / "kernel.sock"
    proc1 = _spawn_daemon(binary, sock_path)
    k1 = kernel.DxKernel(socket_path=sock_path)
    try:
        assert k1.ping()["pong"] is True
    finally:
        k1.close()
    proc1.kill()
    proc1.wait()
    assert sock_path.exists()  # SIGKILL leaves the socket inode on disk
    # A second daemon on the SAME path must come up (it unlinks the stale file).
    proc2 = _spawn_daemon(binary, sock_path)
    k2 = kernel.DxKernel(socket_path=sock_path)
    try:
        assert k2.ping()["pong"] is True
        assert k2._sock is not None
    finally:
        k2.close()
        proc2.kill()
        proc2.wait()


def test_falls_back_then_recovers(sock_dir):
    # A client that started in spawn-fallback (daemon down) must transparently
    # re-attach to the shared socket once a daemon appears AND reap its private
    # fallback proc — the transports are mutually exclusive (no orphan).
    binary = _require_binary()
    sock_path = sock_dir / "kernel.sock"
    k = kernel.DxKernel(socket_path=sock_path)
    proc = None
    try:
        # No daemon yet → spawn fallback.
        assert k.ping()["pong"] is True
        assert k._sock is None
        assert k._proc is not None
        fallback_proc = k._proc
        # Daemon comes up at the path.
        proc = _spawn_daemon(binary, sock_path)
        # Next request re-attaches to the socket and reaps the fallback.
        assert k.ping()["pong"] is True
        assert k._sock is not None
        assert k._proc is None
        assert fallback_proc.wait(timeout=5) is not None  # the orphan was killed
    finally:
        k.close()
        if proc is not None:
            proc.kill()
            proc.wait()
