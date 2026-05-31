"""Shared SVI reference vectors — Python side.

Runs every SVI golden vector through Python's crypto/vol_surface. The matching
OCaml test is ocaml/test/test_svi_vectors.ml; the runtime kernel-parity test is
tests/unit/trading/hedging/test_svi_parity.py. SVI is the one exotic with an
exact cross-language twin (identical Gatheral closed form, pure arithmetic), so
the tolerance is 1e-12 — if either side drifts, one test breaks. Never "fix" by
loosening the tolerance (ADR-009).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.domains.crypto.vol_surface import (
    SVIParams,
    VolSurfaceFitter,
    _svi_total_variance,
)

VECTORS_PATH = Path(__file__).parent.parent.parent / "shared_test_vectors" / "svi_reference.json"

_SPEC = json.loads(VECTORS_PATH.read_text())
_TOL = _SPEC["tolerances"]
_FITTER = VolSurfaceFitter()


def _params(inp: dict) -> SVIParams:
    return SVIParams(a=inp["a"], b=inp["b"], rho=inp["rho"], m=inp["m"], sigma=inp["sigma"])


@pytest.mark.parametrize(
    "vec",
    _SPEC["vectors"],
    ids=[
        f"k={v['inputs']['log_moneyness']}_t={v['inputs']['tte_years']}" for v in _SPEC["vectors"]
    ],
)
def test_svi_vector(vec: dict) -> None:
    inp, exp = vec["inputs"], vec["expected"]
    p = _params(inp)
    w = float(_svi_total_variance(inp["log_moneyness"], p))
    assert abs(w - exp["total_variance"]) <= _TOL["total_variance"]
    iv = _FITTER.interpolate_vol(p, inp["log_moneyness"], inp["tte_years"])
    assert abs(iv - exp["iv"]) <= _TOL["iv"]
