"""Synchronous bridge to the OCaml Sibyl-DX quant kernel (ADR-007).

Sibyl's OCaml engine (``ocaml/``) owns the production pricing + hedge-policy
math. Historically Python could only exchange files with it over
``/tmp/sibyl-dx`` IPC; this module gives Python a direct, synchronous *call*
into the same compiled engine by shelling out to ``sibyl-dx <subcommand>``,
which reads a JSON request on stdin and writes a JSON response on stdout.

:func:`call_ocaml` is intentionally a thin, single-spawn-per-call shim: correct
and debuggable, but it pays ~30-80 ms of OCaml/Core process startup per call.
That is fine for offline parity checks and per-chain batch work; for per-tick
hot paths use the persistent :class:`DxKernel` (ADR-007 phase A2), which holds a
warm kernel — either a private spawned ``serve`` subprocess or, via
``$SIBYL_DX_KERNEL_SOCK``, a ``serve -socket PATH`` daemon shared by the whole
fleet — so each call is a sub-ms round-trip.

Binary resolution order:
    1. ``$SIBYL_DX_BIN``
    2. ``<repo>/ocaml/_build/default/bin/main.exe``  (matches ``deploy/systemd``,
       which runs the built ``main.exe`` directly rather than an installed
       ``sibyl-dx`` on ``PATH``).
"""

from __future__ import annotations

import json
import os
import select
import socket
import subprocess
import threading
from pathlib import Path
from typing import IO, Any

__all__ = [
    "DxKernel",
    "KernelError",
    "OCamlKernelUnavailable",
    "call_ocaml",
    "get_kernel",
    "nn_forward",
    "ocaml_binary_path",
]

_DEFAULT_REL = Path("ocaml") / "_build" / "default" / "bin" / "main.exe"


class KernelError(RuntimeError):
    """The OCaml kernel ran but returned an error payload or a non-zero exit."""


class OCamlKernelUnavailable(FileNotFoundError):
    """The compiled ``sibyl-dx`` binary could not be located.

    Build it with ``cd ocaml && dune build`` or set ``$SIBYL_DX_BIN``.
    """


def _repo_root() -> Path:
    # src/sibyl/ocaml/kernel.py -> parents[3] == repo root.
    return Path(__file__).resolve().parents[3]


def ocaml_binary_path() -> Path:
    """Resolve the ``sibyl-dx`` binary path.

    Raises :class:`OCamlKernelUnavailable` if it cannot be found, so callers can
    cleanly fall back to a Python implementation rather than crash.
    """
    env = os.environ.get("SIBYL_DX_BIN")
    candidate = Path(env) if env else _repo_root() / _DEFAULT_REL
    if not candidate.exists():
        raise OCamlKernelUnavailable(
            f"sibyl-dx binary not found at {candidate}. "
            "Set $SIBYL_DX_BIN or build it: cd ocaml && dune build"
        )
    return candidate


def call_ocaml(
    subcommand: str,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Invoke ``sibyl-dx <subcommand>`` with a JSON request on stdin.

    Returns the parsed stdout JSON object. Raises
    :class:`OCamlKernelUnavailable` if the binary is missing, or
    :class:`KernelError` on a non-zero exit / an ``{"error": ...}`` response.
    """
    binary = ocaml_binary_path()
    request = json.dumps(payload).encode("utf-8")
    proc = subprocess.run(  # noqa: S603 - trusted in-repo binary, no shell
        [str(binary), subcommand],
        input=request,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        # The subcommand prints {"error": ...} to stdout on a handled failure;
        # fall back to stderr for crashes.
        detail = (
            proc.stdout.decode("utf-8", "replace").strip()
            or proc.stderr.decode("utf-8", "replace").strip()
        )
        raise KernelError(f"sibyl-dx {subcommand} exited {proc.returncode}: {detail}")
    try:
        result: dict[str, Any] = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise KernelError(
            f"sibyl-dx {subcommand} returned non-JSON stdout: {proc.stdout!r}"
        ) from exc
    if "error" in result:
        raise KernelError(f"sibyl-dx {subcommand}: {result['error']}")
    return result


def nn_forward(
    net: dict[str, Any],
    inputs: list[list[float]],
    *,
    normalizer: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> list[list[float]]:
    """Run the OCaml ``Nn_inference`` forward pass over ``inputs`` using ``net``.

    ``net`` is the ``{"layers": [...]}`` weights dict — the same schema
    :func:`sibyl.trading.hedging.policy_inference.load_policy` consumes. Returns
    one output row per input row, computed by the *same* OCaml code path the
    production ``Deep_hedger`` strategy uses. Compare against
    ``HedgePolicyNet.forward`` for cross-language parity (see
    ``tests/unit/trading/hedging/test_nn_ocaml_parity.py``).
    """
    payload: dict[str, Any] = {"weights": net, "inputs": inputs}
    if normalizer is not None:
        payload["normalizer"] = normalizer
    result = call_ocaml("nn-forward", payload, timeout=timeout)
    outputs: list[list[float]] = result["outputs"]
    return outputs


# ── Persistent daemon client (ADR-007 A2) ──────────────────────────────────


class DxKernel:
    """Long-lived ``sibyl-dx serve`` daemon client, over a socket or stdio.

    Speaks newline-delimited JSON-RPC to a warm OCaml kernel, so each call costs
    a round-trip (sub-ms) instead of the ~30-80 ms OCaml/Core startup that
    :func:`call_ocaml` pays per spawn. That makes the kernel usable from
    per-tick hosts (market maker, beta hedge), not just per-chain batch work.

    Two transports, chosen at construction:

    * **Shared socket** (opt-in via ``socket_path=`` or ``$SIBYL_DX_KERNEL_SOCK``):
      connect to a ``sibyl-dx serve -socket PATH`` daemon that the whole sibyl-dx
      systemd fleet shares (one warm kernel for all clients — the daemon runs a
      thread per connection). If the daemon is down/absent, transparently
      **falls back to spawning a private stdio daemon**, so a missing daemon
      degrades latency, never correctness.
    * **Private stdio** (default, unchanged): spawn one ``sibyl-dx serve``
      subprocess and talk over its pipes — what every existing call site uses.

    Thread-safe: :meth:`request` serializes calls under a lock (the wire is a
    single ordered request/response stream). Self-healing: a dead transport is
    transparently rebuilt up to ``restart_limit`` times per call. Fail-soft:
    raises :class:`OCamlKernelUnavailable` / :class:`KernelError` so callers can
    fall back to a Python implementation rather than crash.

    Usage::

        kernel = get_kernel()                 # process-wide singleton
        out = kernel.nn_forward(net, inputs)  # sub-ms after warmup
        px = kernel.request("price.heston", {"spot": 100, "strike": 100, ...})
    """

    def __init__(
        self,
        *,
        binary: str | Path | None = None,
        socket_path: str | Path | None = None,
        restart_limit: int = 3,
    ) -> None:
        # Socket mode is opt-in: explicit arg, else $SIBYL_DX_KERNEL_SOCK. When
        # unset we spawn one private stdio daemon per client (unchanged default —
        # every existing call site and test keeps its exact semantics).
        env_sock = os.environ.get("SIBYL_DX_KERNEL_SOCK")
        chosen = socket_path if socket_path is not None else env_sock
        self._socket_path: str | None = str(chosen) if chosen else None
        # In socket mode the binary is only needed for the spawn fallback, and a
        # consumer host may not have it built — so resolve lazily. In spawn mode
        # resolve eagerly to fail fast (preserves the old construction contract).
        if binary is not None:
            self._binary: str | None = str(binary)
        elif self._socket_path is not None:
            self._binary = None
        else:
            self._binary = str(ocaml_binary_path())
        self._proc: subprocess.Popen[str] | None = None
        self._sock: socket.socket | None = None
        self._rfile: IO[str] | None = None
        self._wfile: IO[str] | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._restart_limit = max(1, restart_limit)

    # ── private stdio transport ─────────────────────────────────────────────
    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            # Lazy binary resolution for socket-mode fallback (raises
            # OCamlKernelUnavailable if absent — a subclass of OSError, so the
            # request() retry loop treats it as a transport failure).
            if self._binary is None:
                self._binary = str(ocaml_binary_path())
            self._proc = subprocess.Popen(  # noqa: S603 - trusted in-repo binary, no shell
                [self._binary, "serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,  # line-buffered: one request/response per line
            )
        return self._proc

    def _kill_proc(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=5)  # reap, so a flapping socket can't leak zombies
            except (OSError, subprocess.TimeoutExpired):
                pass
            self._proc = None

    # ── shared socket transport ─────────────────────────────────────────────
    def _connect_sock(self) -> bool:
        """Connect to the shared daemon. Return True on success, False if down."""
        assert self._socket_path is not None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(self._socket_path)
        except OSError:
            return False
        self._sock = s
        # Text line-buffered file wrappers mirror the Popen stdio interface, so
        # request() is transport-agnostic. They share the socket fd; select()
        # on the read wrapper sees the same fd.
        self._rfile = s.makefile("r", encoding="utf-8")
        self._wfile = s.makefile("w", encoding="utf-8")
        # The shared socket is live again — reap any private fallback daemon we
        # spawned while it was down, so the two transports stay mutually
        # exclusive (no orphaned subprocess across a down→up recovery).
        self._kill_proc()
        return True

    def _close_sock(self) -> None:
        for f in (self._rfile, self._wfile):
            if f is not None:
                try:
                    f.close()
                except OSError:
                    pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = self._rfile = self._wfile = None

    # ── transport selection ─────────────────────────────────────────────────
    def _ensure_transport(self) -> tuple[IO[str], IO[str]]:
        """Return ``(wfile, rfile)`` for the active transport.

        Prefers the shared socket daemon; if it is down/absent, degrades to a
        private spawned stdio daemon for this client.
        """
        if self._socket_path is not None:
            if self._sock is None and not self._connect_sock():
                proc = self._ensure_proc()
                assert proc.stdin is not None and proc.stdout is not None
                return proc.stdin, proc.stdout
            assert self._wfile is not None and self._rfile is not None
            return self._wfile, self._rfile
        proc = self._ensure_proc()
        assert proc.stdin is not None and proc.stdout is not None
        return proc.stdin, proc.stdout

    def _reset_transport(self) -> None:
        """Tear down BOTH transports so the next call rebuilds cleanly.

        Tearing both down (not just whichever is active) keeps the transports
        mutually exclusive: a stale fallback ``_proc`` can never be silently
        reused after the socket recovers, and the active socket is dropped on
        any transport error.
        """
        self._close_sock()
        self._kill_proc()

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> Any:
        """Send one request, return the ``result`` value (or raise KernelError)."""
        with self._lock:
            last_exc: Exception | None = None
            for _ in range(self._restart_limit):
                try:
                    wfile, rfile = self._ensure_transport()
                    self._next_id += 1
                    rid = self._next_id
                    line = json.dumps({"id": rid, "method": method, "params": params or {}})
                    wfile.write(line + "\n")
                    wfile.flush()
                    # Bound the blocking readline so a wedged daemon can't hang us.
                    ready, _, _ = select.select([rfile], [], [], timeout)
                    if not ready:
                        raise KernelError(f"sibyl-dx serve: '{method}' timed out after {timeout}s")
                    resp_line = rfile.readline()
                    if not resp_line:
                        raise KernelError("sibyl-dx serve closed connection (daemon died)")
                    resp = json.loads(resp_line)
                    if resp.get("error"):
                        # A handler-level error is a real result, not a transport
                        # failure — surface it without tearing down the transport.
                        raise KernelError(f"{method}: {resp['error']}")
                    return resp.get("result")
                except KernelError as exc:
                    # Distinguish handler errors (don't reset) from transport
                    # errors (reset). Handler errors carry the "method:" prefix.
                    if str(exc).startswith(f"{method}:"):
                        raise
                    last_exc = exc
                    self._reset_transport()
                except (BrokenPipeError, ValueError, json.JSONDecodeError, OSError) as exc:
                    last_exc = exc
                    self._reset_transport()
            raise KernelError(
                f"sibyl-dx serve failed after {self._restart_limit} attempt(s): {last_exc}"
            )

    def ping(self) -> dict[str, Any]:
        result: dict[str, Any] = self.request("ping")
        return result

    def nn_forward(
        self,
        net: dict[str, Any],
        inputs: list[list[float]],
        *,
        normalizer: dict[str, Any] | None = None,
    ) -> list[list[float]]:
        """Daemon-resident NN forward pass (see :func:`nn_forward` for the spawn variant)."""
        params: dict[str, Any] = {"weights": net, "inputs": inputs}
        if normalizer is not None:
            params["normalizer"] = normalizer
        outputs: list[list[float]] = self.request("nn.forward", params)["outputs"]
        return outputs

    def close(self) -> None:
        with self._lock:
            self._close_sock()
            self._kill_proc()

    def __enter__(self) -> DxKernel:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


_default_kernel: DxKernel | None = None
_default_kernel_lock = threading.Lock()


def get_kernel() -> DxKernel:
    """Return the process-wide :class:`DxKernel` singleton (lazy, thread-safe).

    Raises :class:`OCamlKernelUnavailable` if the binary is missing.
    """
    global _default_kernel
    with _default_kernel_lock:
        if _default_kernel is None:
            _default_kernel = DxKernel()
        return _default_kernel
