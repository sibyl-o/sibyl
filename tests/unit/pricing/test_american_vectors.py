"""Shared American (BAW) reference vectors — Python side.

Validates the Python BAWPricer against the same golden the OCaml
`American.price_call` validates against (`american_reference.json`). The OCaml
test is `ocaml/test/test_american_vectors.ml`.

Each vector is priced with `BAWPricer().price_call(..., r=rate)` — the per-call
rate path that this increment FIXED (it previously ignored the per-call `r` in
the European leg and used `self._r`; cross-language differential testing caught
it). Pre-fix, vectors with `rate != 0.05` diverged ~1%.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.domains.crypto.american_pricer import BAWPricer

VECTORS_PATH = (
    Path(__file__).parent.parent.parent / "shared_test_vectors" / "american_reference.json"
)

_SPEC = json.loads(VECTORS_PATH.read_text())
_TOL = _SPEC["tolerances"]


@pytest.mark.parametrize(
    "vec",
    _SPEC["vectors"],
    ids=[
        f"S{v['inputs']['spot']}_K{v['inputs']['strike']}_r{v['inputs']['rate']}"
        for v in _SPEC["vectors"]
    ],
)
def test_american_vector(vec: dict) -> None:
    inp, exp = vec["inputs"], vec["expected"]
    res = BAWPricer().price_call(
        S=inp["spot"], K=inp["strike"], T=inp["tte_days"] / 365.0, sigma=inp["vol"], r=inp["rate"]
    )
    assert res.european_price == pytest.approx(
        exp["european_price"], abs=_TOL["european_price"], rel=0.0
    )
    assert res.american_price == pytest.approx(
        exp["american_price"], abs=_TOL["american_price"], rel=0.0
    )
    assert res.early_exercise_premium == pytest.approx(
        exp["early_exercise_premium"], abs=_TOL["early_exercise_premium"], rel=0.0
    )
    assert res.critical_price == pytest.approx(
        exp["critical_price"], abs=_TOL["critical_price"], rel=0.0
    )
