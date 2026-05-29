"""Synchronous bridge to the OCaml Sibyl-DX quant kernel (ADR-007).

Sibyl's OCaml engine (``ocaml/``) owns the production pricing + hedge-policy
math. Historically Python could only exchange files with it over
``/tmp/sibyl-dx`` IPC; this module gives Python a direct, synchronous *call*
into the same compiled engine by shelling out to ``sibyl-dx <subcommand>``,
which reads a JSON request on stdin and writes a JSON response on stdout.

It is intentionally a thin, single-spawn-per-call shim: correct and debuggable,
but it pays ~30-80 ms of OCaml/Core process startup per call. That is fine for
offline parity checks and per-chain batch work; it is **not** for per-tick hot
paths (the market-maker / beta-hedge loops stay on the NumPy twin in
``sibyl.trading.hedging.policy_inference`` until the persistent ``serve`` daemon
lands — ADR-007 phase A2). Every future call site should import this one helper
so swapping the spawn for the daemon is a one-file change.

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
import subprocess
import threading
from pathlib import Path
from typing import Any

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
    """Long-lived ``sibyl-dx serve`` daemon client.

    Spawns ONE persistent OCaml process and speaks newline-delimited JSON-RPC
    over its stdio, so each call costs a pipe round-trip (sub-ms) instead of the
    ~30-80 ms OCaml/Core startup that :func:`call_ocaml` pays per spawn. That
    makes the kernel usable from per-tick hosts (market maker, beta hedge), not
    just per-chain batch work.

    Thread-safe: :meth:`request` serializes calls under a lock (the wire is a
    single ordered request/response stream). Self-healing: a crashed daemon is
    transparently restarted up to ``restart_limit`` times per call. Fail-soft:
    raises :class:`OCamlKernelUnavailable` / :class:`KernelError` so callers can
    fall back to a Python implementation rather than crash.

    Usage::

        kernel = get_kernel()                 # process-wide singleton
        out = kernel.nn_forward(net, inputs)  # sub-ms after warmup
        px = kernel.request("price.heston", {"spot": 100, "strike": 100, ...})
    """

    def __init__(self, *, binary: str | Path | None = None, restart_limit: int = 3) -> None:
        # Resolve eagerly so construction fails fast if the binary is absent.
        self._binary = str(binary) if binary is not None else str(ocaml_binary_path())
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._restart_limit = max(1, restart_limit)

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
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
            except OSError:
                pass
            self._proc = None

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
                    proc = self._ensure_proc()
                    assert proc.stdin is not None and proc.stdout is not None
                    self._next_id += 1
                    rid = self._next_id
                    line = json.dumps({"id": rid, "method": method, "params": params or {}})
                    proc.stdin.write(line + "\n")
                    proc.stdin.flush()
                    # Bound the blocking readline so a wedged daemon can't hang us.
                    ready, _, _ = select.select([proc.stdout], [], [], timeout)
                    if not ready:
                        raise KernelError(f"sibyl-dx serve: '{method}' timed out after {timeout}s")
                    resp_line = proc.stdout.readline()
                    if not resp_line:
                        raise KernelError("sibyl-dx serve closed stdout (daemon died)")
                    resp = json.loads(resp_line)
                    if resp.get("error"):
                        # A handler-level error is a real result, not a transport
                        # failure — surface it without restarting the daemon.
                        raise KernelError(f"{method}: {resp['error']}")
                    return resp.get("result")
                except KernelError as exc:
                    # Distinguish handler errors (don't restart) from transport
                    # errors (restart). Handler errors carry the "method:" prefix.
                    if str(exc).startswith(f"{method}:"):
                        raise
                    last_exc = exc
                    self._kill_proc()
                except (BrokenPipeError, ValueError, json.JSONDecodeError, OSError) as exc:
                    last_exc = exc
                    self._kill_proc()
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
