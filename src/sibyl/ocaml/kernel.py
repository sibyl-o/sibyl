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
import subprocess
from pathlib import Path
from typing import Any

__all__ = [
    "KernelError",
    "OCamlKernelUnavailable",
    "call_ocaml",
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
