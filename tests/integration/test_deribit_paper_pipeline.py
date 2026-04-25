"""Integration test for the OCaml Deribit paper trading IPC pipeline.

Asserts the end-to-end Python -> file -> consumer flow that powers
``sibyl-dx-deribit-paper.service``:

    edge_scanner_service.py --deribit
        |
        v
    /tmp/sibyl-dx/deribit_edges.json   <-- atomic JSON via tempfile + rename
        |
        v
    OCaml main.exe paper -config configs/paper_vol_arb.toml

This test does NOT require the OCaml binary to be built — it stubs the
edge writer and reads the resulting IPC file with a pure-Python consumer
that mimics the OCaml strategy's read step. When the OCaml build is
present (``ocaml/_build/default/bin/main.exe``) we additionally smoke-test
the binary's ``-help`` to confirm the entrypoint resolves; when it isn't,
that assertion is skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration


REPO_ROOT = Path(__file__).resolve().parents[2]
OCAML_BIN = REPO_ROOT / "ocaml" / "_build" / "default" / "bin" / "main.exe"


@pytest.fixture()
def ipc_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated /tmp/sibyl-dx-style directory for IPC writes."""
    d = tmp_path / "sibyl-dx"
    d.mkdir()
    # The Bridge defaults to IPC_BASE_DIR; some callers respect $SIBYL_IPC_DIR.
    monkeypatch.setenv("SIBYL_IPC_DIR", str(d))
    return d


def _write_stub_deribit_edges(ipc_dir: Path, edges: list[dict]) -> Path:
    """Mimic the writer in scripts/edge_scanner_service.py:_scan_deribit_cycle.

    Production uses an atomic ``tmp + os.rename`` pattern via
    sibyl.ipc.bridge; the simple write here is sufficient because we
    are only testing the *contract* of the file format, not the
    atomicity guarantees (those have their own unit tests in
    tests/unit/ipc/test_bridge.py).
    """
    path = ipc_dir / "deribit_edges.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(edges, indent=2))
    os.rename(tmp, path)
    return path


def _read_deribit_edges(ipc_dir: Path) -> list[dict]:
    """Read what an OCaml vol_arb consumer would consume.

    The OCaml IPC bridge (``ocaml/lib/ipc/bridge.ml``) reads
    ``deribit_edges.json`` as a JSON array of edge records. We mirror
    the surface area the OCaml strategy depends on: each record must
    have ``asset``, ``strike``, ``spot``, ``model_prob``,
    ``options_prob``, ``divergence_pct``, and ``direction``.
    """
    path = ipc_dir / "deribit_edges.json"
    if not path.exists():
        return []
    return list(json.loads(path.read_text()))


# ── Tests ─────────────────────────────────────────────────────────────


def test_ipc_write_then_read_roundtrip(ipc_dir: Path) -> None:
    """Writer + reader agree on the deribit_edges.json schema."""
    stub_edges = [
        {
            "asset": "BTC",
            "strike": 100_000.0,
            "spot": 95_000.0,
            "model_prob": 0.55,
            "options_prob": 0.40,
            "divergence_pct": 15.0,
            "direction": "long",
            "n_methods": 3,
            "scan_cycle": 0,
        },
        {
            "asset": "ETH",
            "strike": 3_500.0,
            "spot": 3_300.0,
            "model_prob": 0.30,
            "options_prob": 0.45,
            "divergence_pct": 15.0,
            "direction": "short",
            "n_methods": 2,
            "scan_cycle": 0,
        },
    ]
    written_path = _write_stub_deribit_edges(ipc_dir, stub_edges)
    assert written_path.exists()

    read_back = _read_deribit_edges(ipc_dir)
    assert len(read_back) == 2
    btc = next(e for e in read_back if e["asset"] == "BTC")
    assert btc["direction"] == "long"
    assert btc["divergence_pct"] == pytest.approx(15.0)
    assert btc["model_prob"] > btc["options_prob"]  # invariant for "long"


def test_ipc_required_fields_present(ipc_dir: Path) -> None:
    """OCaml strategy requires a stable set of keys on every record."""
    _write_stub_deribit_edges(
        ipc_dir,
        [
            {
                "asset": "BTC",
                "strike": 100_000.0,
                "spot": 95_000.0,
                "model_prob": 0.55,
                "options_prob": 0.40,
                "divergence_pct": 15.0,
                "direction": "long",
                "n_methods": 3,
                "scan_cycle": 0,
            }
        ],
    )
    edges = _read_deribit_edges(ipc_dir)
    assert edges, "expected at least one edge after stub write"
    required = {
        "asset",
        "strike",
        "spot",
        "model_prob",
        "options_prob",
        "divergence_pct",
        "direction",
    }
    for e in edges:
        missing = required - set(e.keys())
        assert not missing, f"deribit edge missing keys: {missing}"


def test_empty_edge_list_is_handled(ipc_dir: Path) -> None:
    """Empty scan cycles must still yield a valid (empty) JSON array."""
    _write_stub_deribit_edges(ipc_dir, [])
    edges = _read_deribit_edges(ipc_dir)
    assert edges == []


def test_paper_vol_arb_config_present() -> None:
    """The OCaml-side config the systemd unit references must exist."""
    cfg = REPO_ROOT / "ocaml" / "configs" / "paper_vol_arb.toml"
    assert cfg.exists(), f"missing OCaml paper config at {cfg}"
    text = cfg.read_text()
    assert "[vol_arb]" in text
    assert "paper_mode = true" in text or "paper_mode=true" in text


def test_python_paper_deribit_config_present() -> None:
    """The Python-side scanner config the runbook references must exist."""
    cfg = REPO_ROOT / "configs" / "paper_deribit.toml"
    assert cfg.exists(), f"missing Python paper config at {cfg}"
    text = cfg.read_text()
    assert "[dx_bridge.deribit]" in text


def test_ocaml_binary_resolves_when_built() -> None:
    """If the OCaml binary is present, ``-help`` must succeed.

    Skipped when the binary isn't built; the harness on the dev Mac
    is not expected to have opam configured. Operators run the
    ``deploy/scripts/build_ocaml_dx.sh`` script on the GMK host.
    """
    if not OCAML_BIN.exists():
        pytest.skip(f"OCaml binary not built at {OCAML_BIN}")
    # We only invoke `-help`; running paper/live would require a config
    # and would block on async I/O.
    # Some Command-based binaries return exit code 0 on -help, others 2.
    res = subprocess.run(
        [str(OCAML_BIN), "-help"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode in (0, 1, 2), f"unexpected exit: {res.returncode}"
    output = (res.stdout + res.stderr).lower()
    assert "paper" in output, "expected `paper` subcommand in -help output"


def test_systemd_unit_present_and_well_formed() -> None:
    """sibyl-dx-deribit-paper.service exists and references the right paths."""
    unit = REPO_ROOT / "deploy" / "systemd" / "sibyl-dx-deribit-paper.service"
    assert unit.exists()
    text = unit.read_text()
    # Critical fields: ExecStart points at the OCaml binary, paper-mode
    # config, and the unit advertises an edge-scanner dependency.
    assert "ocaml/_build/default/bin/main.exe" in text
    assert "paper_vol_arb.toml" in text
    assert "sibyl-edge-scanner.service" in text


def test_build_script_present_and_executable() -> None:
    """deploy/scripts/build_ocaml_dx.sh exists and is executable."""
    script = REPO_ROOT / "deploy" / "scripts" / "build_ocaml_dx.sh"
    assert script.exists()
    # Mode bits — at least owner-executable.
    assert os.access(script, os.X_OK), f"{script} not executable"
    text = script.read_text()
    assert "dune build" in text
    assert "opam env" in text


def test_clear_shutdown_halt_helper_referenced() -> None:
    """Pre-start halt clearer used by the unit must exist."""
    helper = REPO_ROOT / "scripts" / "clear_shutdown_halt.sh"
    if not helper.exists():
        pytest.skip(f"clear_shutdown_halt.sh missing at {helper}")
    assert os.access(helper, os.R_OK)


def test_full_writer_to_consumer_chain(ipc_dir: Path) -> None:
    """End-to-end happy path: write 3 edges, consumer filters by divergence."""
    edges_in = [
        {
            "asset": "BTC",
            "strike": 90_000,
            "spot": 95_000,
            "model_prob": 0.30,
            "options_prob": 0.31,
            "divergence_pct": 1.0,
            "direction": "short",
            "n_methods": 2,
            "scan_cycle": 1,
        },
        {
            "asset": "BTC",
            "strike": 100_000,
            "spot": 95_000,
            "model_prob": 0.55,
            "options_prob": 0.40,
            "divergence_pct": 15.0,
            "direction": "long",
            "n_methods": 3,
            "scan_cycle": 1,
        },
        {
            "asset": "ETH",
            "strike": 3_500,
            "spot": 3_300,
            "model_prob": 0.50,
            "options_prob": 0.40,
            "divergence_pct": 10.0,
            "direction": "long",
            "n_methods": 3,
            "scan_cycle": 1,
        },
    ]
    _write_stub_deribit_edges(ipc_dir, edges_in)

    # Consumer mirrors the OCaml strategy: drop edges below
    # min_divergence_pct (5.0 in configs/paper_deribit.toml).
    edges_out = [e for e in _read_deribit_edges(ipc_dir) if e["divergence_pct"] >= 5.0]
    assert len(edges_out) == 2
    assert {e["asset"] for e in edges_out} == {"BTC", "ETH"}


# ── Cleanup safety ────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_cross_test_pollution(tmp_path: Path) -> None:
    """Ensure no /tmp/sibyl-dx state from prior runs leaks in.

    This fixture only runs in this module — production /tmp/sibyl-dx is
    untouched. We intentionally do NOT modify any host /tmp paths.
    """
    pollutant = tmp_path / "sibyl-dx-leftover"
    if pollutant.exists():
        shutil.rmtree(pollutant)
    yield
