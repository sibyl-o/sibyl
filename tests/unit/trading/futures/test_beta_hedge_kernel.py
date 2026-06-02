"""A2 kernel-resident inference for the equity-index beta hedge (ADR-007).

The beta-hedge policy modulation can run its NN forward pass through the warm
OCaml ``Deep_hedger`` kernel (``get_kernel``) instead of the NumPy twin, gated by
``use_kernel_inference`` (default off). These tests pin three properties:

* **parity** — when the binary is present, the kernel forward equals the twin
  forward to 1e-9, so the modulated integer hedge target is identical either way;
* **fail-soft** — a raising/absent kernel falls back to the twin, never crashes;
* **default-off** — the kernel is not consulted at all unless the flag is set.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.ocaml import kernel
from sibyl.trading.futures.equity_index_beta_hedge import (
    EquityIndexBetaHedge,
    EquityIndexBetaHedgeConfig,
)

# input_dim=8 single-layer tanh net — matches the 8 hedge features
# (_build_policy_features) so load_policy infers input_dim=8.
_NET = {
    "layers": [
        {
            "weights": [[0.10, 0.20, -0.10, 0.05, 0.30, -0.20, 0.15, 0.0]],
            "biases": [0.05],
            "activation": "tanh",
        }
    ]
}
_NORM = {"means": [0.0] * 8, "stds": [1.0] * 8}  # identity → x passes through


def _policy_files(tmp_path: Path) -> tuple[str, str]:
    net_path = tmp_path / "policy.json"
    norm_path = tmp_path / "norm.json"
    net_path.write_text(json.dumps(_NET))
    norm_path.write_text(json.dumps(_NORM))
    return str(net_path), str(norm_path)


def _strat(tmp_path: Path, *, use_kernel: bool) -> EquityIndexBetaHedge:
    policy_path, norm_path = _policy_files(tmp_path)
    cfg = EquityIndexBetaHedgeConfig(
        policy_path=policy_path,
        normalizer_path=norm_path,
        use_kernel_inference=use_kernel,
        state_dir=str(tmp_path),
    )
    return EquityIndexBetaHedge(cfg)


@pytest.fixture
def _require_ocaml() -> None:
    try:
        kernel.ocaml_binary_path()
    except kernel.OCamlKernelUnavailable:
        pytest.skip("sibyl-dx binary not built (cd ocaml && dune build)")


def test_kernel_forward_matches_numpy_twin(_require_ocaml, tmp_path: Path) -> None:
    strat = _strat(tmp_path, use_kernel=True)
    policy = strat._load_policy()
    assert policy is not None
    feats = strat._build_policy_features(current_hedge_quantity=-2, input_dim=policy.input_dim)
    x = strat._normalizer.normalize(feats)  # type: ignore[attr-defined]

    twin = float(policy.forward_scalar(x))  # type: ignore[attr-defined]
    via_kernel = strat._forward_policy_scalar(policy, x)
    assert via_kernel == pytest.approx(twin, abs=1e-9)

    # The modulated integer hedge target must be identical kernel-vs-twin.
    strat_off = _strat(tmp_path, use_kernel=False)
    strat_off._load_policy()
    t_on = strat._policy_modulated_target(analytical_target=-5, current_hedge_quantity=-1)
    t_off = strat_off._policy_modulated_target(analytical_target=-5, current_hedge_quantity=-1)
    assert t_on == t_off


def test_falls_back_to_twin_when_kernel_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> object:
        raise kernel.OCamlKernelUnavailable("no binary")

    monkeypatch.setattr("sibyl.ocaml.kernel.get_kernel", boom)
    strat = _strat(tmp_path, use_kernel=True)
    policy = strat._load_policy()
    assert policy is not None
    x = strat._normalizer.normalize(  # type: ignore[attr-defined]
        strat._build_policy_features(current_hedge_quantity=0, input_dim=policy.input_dim)
    )
    # Kernel raises → silent fall-through to the NumPy twin (no exception).
    assert strat._forward_policy_scalar(policy, x) == pytest.approx(
        float(policy.forward_scalar(x)),
        abs=1e-12,  # type: ignore[attr-defined]
    )


def test_default_off_never_consults_kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # If the flag is off, get_kernel must not even be called — make it explode
    # if it is, so a regression that drops the guard fails loudly here.
    def explode() -> object:
        raise AssertionError("get_kernel called with use_kernel_inference=False")

    monkeypatch.setattr("sibyl.ocaml.kernel.get_kernel", explode)
    strat = _strat(tmp_path, use_kernel=False)  # default-off path
    policy = strat._load_policy()
    assert policy is not None
    x = strat._normalizer.normalize(  # type: ignore[attr-defined]
        strat._build_policy_features(current_hedge_quantity=-3, input_dim=policy.input_dim)
    )
    assert strat._forward_policy_scalar(policy, x) == pytest.approx(
        float(policy.forward_scalar(x)),
        abs=1e-12,  # type: ignore[attr-defined]
    )
