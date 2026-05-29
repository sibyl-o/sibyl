"""Python bridge to the OCaml Sibyl-DX quant kernel (ADR-007).

The OCaml engine (``ocaml/``) owns Sibyl's production pricing and hedge-policy
math. This package lets Python *call* that compiled engine synchronously
instead of only exchanging files over ``/tmp/sibyl-dx`` IPC — the first step
toward retiring hand-maintained Python re-implementations (e.g. the NumPy NN
twin in ``sibyl.trading.hedging.policy_inference``).

See :mod:`sibyl.ocaml.kernel` for the call interface.
"""

from __future__ import annotations

from sibyl.ocaml.kernel import (
    DxKernel,
    KernelError,
    OCamlKernelUnavailable,
    call_ocaml,
    get_kernel,
    nn_forward,
    ocaml_binary_path,
)

__all__ = [
    "DxKernel",
    "KernelError",
    "OCamlKernelUnavailable",
    "call_ocaml",
    "get_kernel",
    "nn_forward",
    "ocaml_binary_path",
]
