"""Unit tests for ``scripts/train_deep_hedger.py`` (T1.3).

Exercises CLI wiring and the OCaml binary roundtrip without requiring torch
or a full training run.
"""

from __future__ import annotations

import importlib.util
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "train_deep_hedger.py"


@pytest.fixture(scope="module")
def script_module():
    """Dynamic import of the CLI script (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location("train_deep_hedger", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_help_works() -> None:
    """`--help` should exit 0 and mention all three subcommands."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for sub in ("train", "evaluate", "export-ocaml"):
        assert sub in result.stdout, f"missing subcommand {sub} in --help"


def test_subcommand_help_works(script_module) -> None:  # noqa: ARG001
    """Each subcommand's `--help` should exit 0."""
    for sub in ("train", "evaluate", "export-ocaml"):
        result = subprocess.run(
            [sys.executable, str(_SCRIPT_PATH), sub, "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{sub} --help failed: {result.stderr}"


def test_invalid_weights_path_exits_nonzero() -> None:
    """export-ocaml with a bogus --weights path should exit non-zero with a clear error."""
    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_PATH),
            "export-ocaml",
            "--weights",
            "/tmp/definitely-not-a-file-xyz.pt",
            "--output",
            "/tmp/out.bin",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "not found" in (result.stderr + result.stdout).lower()


def test_roundtrip_layers_without_torch(script_module, tmp_path) -> None:
    """Exercise ``write_ocaml_binary`` + ``read_ocaml_binary`` end-to-end."""
    layer1 = script_module.ExportedLayer(
        weights=np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], dtype=np.float32),
        biases=np.array([0.1, 0.2], dtype=np.float32),
    )
    layer2 = script_module.ExportedLayer(
        weights=np.array([[0.5, -0.5]], dtype=np.float32),
        biases=np.array([0.0], dtype=np.float32),
    )
    out = tmp_path / "weights.bin"
    script_module.write_ocaml_binary([layer1, layer2], out)

    # Validate header magic by hand.
    raw = out.read_bytes()
    assert raw[:4] == b"SBDH"
    version, n_layers = struct.unpack("<HH", raw[4:8])
    assert version == 1
    assert n_layers == 2

    roundtripped = script_module.read_ocaml_binary(out)
    assert len(roundtripped) == 2
    np.testing.assert_allclose(roundtripped[0].weights, layer1.weights)
    np.testing.assert_allclose(roundtripped[0].biases, layer1.biases)
    np.testing.assert_allclose(roundtripped[1].weights, layer2.weights)
    np.testing.assert_allclose(roundtripped[1].biases, layer2.biases)


def test_state_dict_roundtrip_with_torch(script_module, tmp_path) -> None:
    """Extract layers from a synthetic state_dict, export, and read back."""
    torch = pytest.importorskip("torch")

    # Construct a minimal 2-layer MLP state_dict (matching nn.Sequential naming).
    state_dict = {
        "net.0.weight": torch.tensor([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]),
        "net.0.bias": torch.tensor([0.1, 0.2, 0.3]),
        "net.2.weight": torch.tensor([[0.5, -0.5, 1.0]]),
        "net.2.bias": torch.tensor([0.0]),
    }
    pt_path = tmp_path / "weights.pt"
    torch.save(state_dict, pt_path)

    # Extract via the helper (operates on plain dicts).
    layers = script_module._extract_layers_from_state_dict(state_dict)
    assert len(layers) == 2
    assert layers[0].in_dim == 2
    assert layers[0].out_dim == 3
    assert layers[1].in_dim == 3
    assert layers[1].out_dim == 1

    # Write and read back.
    bin_path = tmp_path / "weights.bin"
    script_module.write_ocaml_binary(layers, bin_path)
    rt = script_module.read_ocaml_binary(bin_path)

    np.testing.assert_allclose(
        rt[0].weights, np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]], dtype=np.float32)
    )
    np.testing.assert_allclose(
        rt[1].weights, np.array([[0.5, -0.5, 1.0]], dtype=np.float32)
    )


def test_forward_matches_ocaml_convention(script_module) -> None:
    """Verify the numpy forward pass matches the documented convention:
    ReLU between hidden layers, identity on the final layer.

    This network matches the hand-computed expectation in the OCaml test:
      layer 1 (2→3, ReLU): W=[[1,0],[0,1],[1,1]], b=[0,0,0]
      layer 2 (3→2, linear): W=[[1,1,1],[-1,0,1]], b=[0.5, 0]
      input  [2.0, -1.0] → output [3.5, -1.0]
    """
    layer1 = script_module.ExportedLayer(
        weights=np.array([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], dtype=np.float32),
        biases=np.array([0.0, 0.0, 0.0], dtype=np.float32),
    )
    layer2 = script_module.ExportedLayer(
        weights=np.array([[1.0, 1.0, 1.0], [-1.0, 0.0, 1.0]], dtype=np.float32),
        biases=np.array([0.5, 0.0], dtype=np.float32),
    )
    out = script_module.nn_forward([layer1, layer2], np.array([2.0, -1.0], dtype=np.float32))
    np.testing.assert_allclose(out, np.array([3.5, -1.0]), atol=1e-5)


def test_write_rejects_dim_mismatch(script_module, tmp_path) -> None:
    """Writing layers whose out/in dims don't chain should raise ValueError."""
    a = script_module.ExportedLayer(
        weights=np.zeros((2, 3), dtype=np.float32),
        biases=np.zeros(2, dtype=np.float32),
    )
    b = script_module.ExportedLayer(
        weights=np.zeros((1, 5), dtype=np.float32),  # expects 5 inputs but prev out=2
        biases=np.zeros(1, dtype=np.float32),
    )
    with pytest.raises(ValueError, match="dim mismatch"):
        script_module.write_ocaml_binary([a, b], tmp_path / "bad.bin")


def test_read_rejects_bad_magic(script_module, tmp_path) -> None:
    """Reading a file with wrong magic should raise ValueError."""
    out = tmp_path / "bad_magic.bin"
    # Fake header with magic 'XXXX', version 1, 1 layer.
    out.write_bytes(b"XXXX" + struct.pack("<HH", 1, 1))
    with pytest.raises(ValueError, match="magic"):
        script_module.read_ocaml_binary(out)
